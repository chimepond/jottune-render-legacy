/*
 * Copyright (c) 2026 Nenad Micic
 * SPDX-License-Identifier: Apache-2.0
 *
 * Feed the JotTune spatial renderer with a continuous PCM source.
 * stdin is stereo, signed 16-bit little-endian PCM at 48 kHz.
 * stdout has the same sample format and the selected route's channels.
 */

#include <inttypes.h>
#include <math.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "src/space/field.h"
#include "sp_binaural_tables.h"

enum {
    SAMPLE_RATE = 48000,
    READ_FRAMES = 256,
    CONTROL_BLOCK = 64,
    CROSSOVERS = 5,
    BANDS = CROSSOVERS + 1,
    SOURCES = BANDS + 2,
    INPUT_FRAME_BYTES = 4
};

typedef struct {
    int width;
    int curved;
    int mirror;
} key_profile;

/* Q30 coefficients for a = 1 - exp(-2*pi*f/48000), at f = 100, 210,
 * 420, 850 and 1800 Hz. The state of each lowpass is persistent. */
static const int32_t lowpass_alpha[CROSSOVERS] = {
    13963656, 29114030, 57438646, 113063023, 225398506
};

/* Representative frequencies for the bands above the bass band. */
static const double band_pitch_hz[CROSSOVERS] = {145, 300, 600, 1200, 2250};

static int read_decimal(const char **arg, int maximum)
{
    const char *p = *arg;
    int value = 0;

    if (*p < '1' || *p > '9') return -1;
    do {
        int digit = *p++ - '0';
        if (value > (maximum - digit) / 10) return -1;
        value = 10 * value + digit;
    } while (*p >= '0' && *p <= '9');
    *arg = p;
    return value;
}

static int parse_profile(const char *arg, key_profile *profile)
{
    if (strncmp(arg, "lin", 3) == 0) {
        profile->curved = 0;
        arg += 3;
    } else if (strncmp(arg, "tanh", 4) == 0) {
        profile->curved = 1;
        arg += 4;
    } else {
        return -1;
    }
    profile->width = read_decimal(&arg, 90);
    if (profile->width < 5 || profile->width % 5 != 0) return -1;
    profile->mirror = strcmp(arg, "-mirror") == 0;
    return *arg == '\0' || profile->mirror ? 0 : -1;
}

static int configure_route(const char *name, sp_field_cfg_t *cfg)
{
    if (strcmp(name, "stereo") == 0) {
        cfg->route = SP_FIELD_PANLAW;
        cfg->panlaw_q15 = 32768;
    } else if (strcmp(name, "binaural") == 0) {
        cfg->route = SP_FIELD_BINAURAL;
        cfg->order = 3;
        cfg->table = &sp_bin_o3[1][0][0];
        cfg->table_shift = SP_BIN_SHIFT;
        if (sp_bin_fs[1] != SAMPLE_RATE) return -1;
    } else if (strcmp(name, "amb1") == 0) {
        cfg->route = SP_FIELD_AMB1;
    } else if (strcmp(name, "amb3") == 0) {
        cfg->route = SP_FIELD_AMB3;
    } else {
        return -1;
    }
    cfg->fs = SAMPLE_RATE;
    cfg->block = CONTROL_BLOCK;
    cfg->near_mm = 100;
    return 0;
}

static void place_sources(sp_field_t *field, const key_profile *profile)
{
    const double radians_per_degree = 0.017453292519943295;

    sp_stereo_set_pos(&field->geo, 0, 0, 1000, 0);
    for (uint32_t i = 0; i < CROSSOVERS; ++i) {
        double midi = 69 + 12 * log2(band_pitch_hz[i] / 440);
        double place = (midi - 60) / 32;
        if (place < -1) place = -1;
        if (place > 1) place = 1;
        if (profile->curved) place = tanh(1.5 * place) / tanh(1.5);
        double angle = profile->width * place * radians_per_degree;
        if (profile->mirror) angle = -angle;
        sp_stereo_set_pos(&field->geo, i + 1,
                          (int32_t)lround(1000 * sin(angle)),
                          (int32_t)lround(1000 * cos(angle)), 0);
    }

    /* A signed side signal at each stereo edge keeps existing L-R content
     * outside the Keys mapping. These sources sum to zero in the omni. */
    sp_stereo_set_pos(&field->geo, BANDS, -1000, 0, 0);
    sp_stereo_set_pos(&field->geo, BANDS + 1, 1000, 0, 0);
}

static int32_t read_sample(const unsigned char *p)
{
    uint32_t bits = (uint32_t)p[0] | ((uint32_t)p[1] << 8);
    return (int32_t)bits - (bits >= 32768 ? 65536 : 0);
}

static void write_sample(unsigned char *p, int16_t value)
{
    uint16_t bits = (uint16_t)value;
    p[0] = (unsigned char)bits;
    p[1] = (unsigned char)(bits >> 8);
}

static void prepare_sources(const unsigned char *input, int32_t *sources,
                            uint32_t frames, int gain, int32_t *state)
{
    for (uint32_t t = 0; t < frames; ++t) {
        int32_t l = read_sample(input + t * INPUT_FRAME_BYTES);
        int32_t r = read_sample(input + t * INPUT_FRAME_BYTES + 2);
        int32_t mid = (int32_t)((int64_t)(l + r) * 16384 * gain / 100);
        int32_t side = (int32_t)((int64_t)(l - r) * 16384 * gain / 100);
        int32_t previous = 0;
        int32_t *frame = sources + t * SOURCES;

        /* The differences telescope: the six bands sum to mid before
         * panning. Each state follows mid within its Q2.30 range. */
        for (uint32_t b = 0; b < CROSSOVERS; ++b) {
            int64_t delta = (int64_t)mid - state[b];
            int64_t step = (delta * lowpass_alpha[b] + (INT64_C(1) << 29))
                         >> 30;
            state[b] += (int32_t)step;
            frame[b] = state[b] - previous;
            previous = state[b];
        }
        frame[CROSSOVERS] = mid - previous;
        frame[BANDS] = side;
        frame[BANDS + 1] = -side;
    }
}

static int render(sp_field_t *field, int gain)
{
    unsigned char input[READ_FRAMES * INPUT_FRAME_BYTES];
    unsigned char output[READ_FRAMES * SP_FIELD_MAX_CH * 2];
    int32_t sources[READ_FRAMES * SOURCES];
    int16_t samples[READ_FRAMES * SP_FIELD_MAX_CH];
    int32_t lowpass[CROSSOVERS] = {0};
    uint64_t clips = 0;
    int has_frames = 0;

    for (;;) {
        size_t bytes = fread(input, 1, sizeof input, stdin);
        if (ferror(stdin)) {
            perror("jottune-pcm: read");
            return 1;
        }
        if (bytes == 0) break;
        if (bytes % INPUT_FRAME_BYTES != 0) {
            fprintf(stderr, "jottune-pcm: incomplete stereo PCM frame\n");
            return 1;
        }

        uint32_t frames = (uint32_t)(bytes / INPUT_FRAME_BYTES);
        has_frames = 1;
        prepare_sources(input, sources, frames, gain, lowpass);

        /* Fixed positions and no FX: only the block phase, FIR ring
         * indices and the special initial boundary depend on the native
         * counter. Renumber by a multiple of every ring and block
         * period while keeping the counter nonzero. */
        if (field->geo.n >= UINT32_C(0x80000000))
            field->geo.n -= UINT32_C(0x40000000);

        uint32_t block_clips = sp_field_render_q30(
            field, sources, SOURCES, SOURCES, samples, frames);
        if (block_clips != 0 && clips == 0)
            fprintf(stderr, "jottune-pcm: native clipping detected; lower input gain\n");
        clips += block_clips;
        uint32_t count = frames * field->ch;
        for (uint32_t i = 0; i < count; ++i)
            write_sample(output + 2 * i, samples[i]);
        if (fwrite(output, 2, count, stdout) != count || fflush(stdout) != 0) {
            perror("jottune-pcm: write");
            return 1;
        }
    }
    if (!has_frames) {
        fprintf(stderr, "jottune-pcm: no PCM frames received\n");
        return 1;
    }
    if (clips != 0)
        fprintf(stderr, "jottune-pcm: native clipped samples=%" PRIu64 "\n",
                clips);
    return 0;
}

int main(int argc, char **argv)
{
    key_profile profile;
    sp_field_cfg_t cfg = {0};
    sp_field_t field;
    int gain = -1;
    const char *gain_arg = "";

    if (argc == 4) {
        gain_arg = argv[3];
        gain = read_decimal(&gain_arg, 100);
    }
    if (argc != 4 || parse_profile(argv[1], &profile) != 0
        || configure_route(argv[2], &cfg) != 0 || gain < 1 || *gain_arg) {
        fprintf(stderr,
                "usage: jottune-pcm PROFILE stereo|binaural|amb1|amb3 GAIN_PERCENT\n"
                "PROFILE: lin5..lin90 or tanh5..tanh90 in steps of 5, optional -mirror\n"
                "GAIN_PERCENT: integer 1..100\n");
        return 2;
    }
    if (sp_field_init(&field, &cfg) != 0) {
        fprintf(stderr, "jottune-pcm: native spatial setup failed\n");
        return 1;
    }
    place_sources(&field, &profile);
#ifdef SIGPIPE
    signal(SIGPIPE, SIG_IGN);
#endif
    return render(&field, gain);
}
