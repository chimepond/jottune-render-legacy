/*
 * Copyright (c) 2026 Nenad Micic
 * SPDX-License-Identifier: Apache-2.0
 *
 * The PCM filter with its native sample counter started at a chosen value.
 * A relay reaches 2^31 samples after 12.4 hours; a test reaches it at once.
 */

#include <stdlib.h>

#define main filter_main
#include "../src/pcm.c"
#undef main

int main(int argc, char **argv)
{
    key_profile profile;
    sp_field_cfg_t cfg = {0};
    sp_field_t field;

    if (argc != 4 || parse_profile(argv[1], &profile) != 0
        || configure_route(argv[2], &cfg) != 0 || sp_field_init(&field, &cfg) != 0)
        return 2;
    place_sources(&field, &profile);
    field.geo.n = (uint32_t)strtoul(argv[3], NULL, 0);
    return render(&field, 55);
}
