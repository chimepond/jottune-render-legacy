# Copyright (c) 2026 Nenad Micic
# SPDX-License-Identifier: Apache-2.0

CC ?= cc
PYTHON ?= python3
SYNTH ?= ../jottune-synth
BUILD := $(abspath build)
ENGINE := $(BUILD)/synth
OBJECTS := $(addprefix $(ENGINE)/,fm_a1.o gen.o space.o fx.o field.o)
TABLES := $(ENGINE)/sp_binaural_tables.h

.PHONY: all engine check
all: build/jottune-pcm

engine:
	$(MAKE) -C "$(SYNTH)" B="$(ENGINE)" SINE_BITS=12 EXP_BITS=10 PHASE64=1 ENV64=1 $(OBJECTS) $(TABLES)

build/jottune-pcm: src/pcm.c engine
	$(CC) $(CPPFLAGS) $(CFLAGS) -std=c99 -O2 -Wall -Wextra -Werror -pedantic \
		-DFM_PHASE64=1 -DFM_ENV64=1 -DFM_SINE_BITS=12 -DFM_EXP_BITS=10 \
		-I"$(SYNTH)" -I"$(SYNTH)/src/host" -I"$(ENGINE)" \
		-o "$@" "$<" $(OBJECTS) $(LDFLAGS) -lm

check: all
	$(PYTHON) -B -m unittest discover -s tests -v
