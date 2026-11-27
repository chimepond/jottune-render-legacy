<!-- Copyright (c) 2026 Nenad Micic -->
<!-- SPDX-License-Identifier: Apache-2.0 -->
# JotTune Render

Convert mixed mono or stereo audio to Keys stereo, binaural stereo, an
Ambisonic field, or a synthetic 7.1.4 speaker mix. The same processor handles
files and continuous radio streams. It builds against the sibling
`jottune-synth` checkout and feeds PCM directly to its native
`sp_field_render_q30` API.

## Build and convert

Use Python 3.10+, Make, a C99 compiler, and FFmpeg with libmp3lame.
Development and tests use FFmpeg 8.0.1. From the `chimepond` workspace:

```sh
cd jottune-render
make
make check
./jottune-render convert mono.mp3 keys30.mp3
./jottune-render convert stereo.mp3 keys45.wav --profile keys45
./jottune-render convert mono.mp3 headphones.wav --route binaural
./jottune-render convert mono.mp3 field.wav --route amb3
./jottune-render convert mono.mp3 speaker-bed.wav --route surround714
```

The converter takes the first audio stream in the input and writes a new
output file. The default MP3 is stereo at 44.1 kHz and 192 kb/s. Set
`--mp3-rate 48000` or `--bitrate 128` when appropriate. WAV uses 48 kHz
signed 16-bit PCM.

| Route | Output | Use |
| --- | --- | --- |
| `stereo` | 2 channels | Radio, speakers and general playback |
| `binaural` | 2 channels | Headphones with the native third-order decoder |
| `amb1` | 4 ACN/SN3D coefficients | First-order Ambisonic decoder input |
| `amb3` | 16 ACN/SN3D coefficients | Third-order Ambisonic decoder input |
| `surround714` | 12 speaker channels | Surround audition and encoder input preparation |

The multichannel routes write WAV or stream raw PCM to stdout. Select
ACN/SN3D explicitly when importing Ambisonic WAVs. The WAV carries a comment
and no speaker assignments for these coefficient channels. The 7.1.4 WAV
carries standard speaker assignments.

## How Keys works on a finished mix

`keys30` uses the `lin30` azimuth profile, whose nominal range is ±30°.
Keys placement in a TL score has access to each voice's note. A mixed
recording only has samples, so this adapter splits the mid signal into six
overlapping bands with a complementary integer filter bank. It places the
bass band at the center and assigns the other five band centers a Keys
position using the original pitch-to-azimuth mapping. Existing stereo
difference feeds the left/right sides separately. Instruments with a shared
frequency range share the derived placement, and a single instrument can span
several bands.

Choose `keys15` or `keys45` for a narrower or wider result, or
`tanh30` for the curved profile. `linH`, `keysH` and `tanhH` accept H
from 5 to 90 in steps of 5. Append `-mirror` to flip the placement of the
derived bands. The stereo difference preserves its orientation. Use
`--gain PERCENT` to adjust the headroom. Defaults are 55% into the native
stereo or surround path, 30% into the Ambisonic path, and 8% into the
binaural filters. Binaural stereo receives 4× gain after decoding and a
−1 dBFS sample-peak limiter. The native processor reports sample clipping
on stderr when the session ends. Audition with your programme material and
check the encoded signal before putting a feed on air.

The 7.1.4 route uses the JotTune stereo render as the basis of a speaker
mix. It anchors the programme in the front pair and center and sends
quieter, band-limited, delayed copies to the sides, back and height channels.
LFE is silent. The resulting positions are an upmix decision made from the
mixed source.

## LLM Radio integration

On 2026-11-27 the station served MP3 via Icecast 2.5.0 and Caddy.
`/stream.mp3` is the existing listener feed. The player and `steer4.html`
use `r0` and `r1` for failover. Its MediaSource mode aligns byte-identical
MP3 frames across relays, and the plain audio mode uses the two URLs for
switchover. See [the station](https://llmradio.net/) and
[steer4](https://llmradio.net/steer4.html).

First try a read-only local monitor. This reads the public stream and sends
the processed MP3 to a local player.

```sh
./jottune-render stream https://llmradio.net/stream.mp3 - --profile keys30 |
  ffplay -nodisp -f mp3 -
```

For a station rollout the operator runs the processor on the Icecast origin
or on a host with a loopback tunnel to it. Provide the destination's source
password as the `JOTTUNE_ICECAST_PASSWORD` environment variable in the
service configuration. Substitute the actual input, local port and username.

```sh
./jottune-render stream http://127.0.0.1:8000/stream.mp3 \
  icecast://source@127.0.0.1:8000/keys30.mp3 --profile keys30
```

Configure both public relays to pull that one encoded `/keys30.mp3` mount.
The client can offer **Original** and **Keys ±30°**. Build both relay URLs
from the selected mount and restart the player on a user-initiated profile
change. Use the same selected path for its plain-audio fallback and
MediaSource branch. For `steer4.html`, pass the selected URLs through
`new AudioPlayer({ relays: ... })` and update its fallback source. For the
main page, also update its relay URL builder and switch targets. Cross-relay
frame matching applies within one rendition. Both relays need the same
encoded bytes and public CORS behavior.

Run the derivative worker under the station's existing supervisor with
restart/backoff. An HTTP input has bounded retries for network errors.
Clean EOF exits, and an output failure tears down the pipeline so the
supervisor can relaunch it. Test a prerecorded file with `--realtime`.
Static/now-playing information served through the station's `/now.json`
can stay separate. Dynamic ICY tags need a separate metadata path because
the PCM processing stage carries audio frames only.

The publisher uses FFmpeg's local Icecast source protocol. The password is
read from the environment and passed to that child process as an argument.
Restrict local process inspection and use a dedicated source credential.
[FFmpeg protocol docs](https://ffmpeg.org/ffmpeg-protocols.html#Icecast) ·
[Icecast mount setup](https://icecast.org/docs/icecast-trunk/basic_setup/)

## Dolby Atmos handoff

`--route surround714` produces the 48 kHz speaker bed for an encoder
workflow. The WAV/raw PCM order is
`FL FR FC LFE BL BR SL SR TFL TFR TBL TBR`. A live PCM handoff can use:

```sh
./jottune-render stream INPUT_URL - --route surround714 --format pcm
```

This stdout stream is interleaved signed 16-bit little-endian PCM. Connect it
to a capture or transport adapter accepted by the chosen encoder. Configure
the encoder's speaker mapping explicitly. For example, AWS Elemental Live
documents its source channel ordering, supported transports and licensed
Dolby Digital Plus with Atmos encoding. Its input order depends on the
source format and must be verified with channel identification signals.
[AWS Elemental Live](https://docs.aws.amazon.com/elemental-live/latest/ug/dolby-atmos-output.html)

Actual Dolby Atmos delivery requires an encoder that produces object
metadata and a compatible bitstream such as Dolby Digital Plus with JOC.
Use a compatible authoring/encoding workflow for files or a supported live
encoder and HLS packager for broadcasts. Keep the stereo feed available.
The HLS packager must use the encoder's actual JOC configuration when
signaling the Atmos rendition. Ordinary FFmpeg E-AC-3 output does not add
JOC. The MP3 and binaural outputs remain conventional stereo.
[Dolby Encoding Engine](https://professional.dolby.com/product/media-processing-and-delivery/dee--dolby-encoding-engine/) ·
[FFmpeg E-AC-3 encoder](https://ffmpeg.org/doxygen/7.1/eac3enc_8c_source.html) ·
[Apple HLS audio requirements](https://developer.apple.com/streaming/hls-authoring-specification-for-apple-devices.html)

The code in this folder is Apache-2.0. The linked synth sources and their
notices are in the sibling checkout.
