# Copyright (c) 2026 Nenad Micic
# SPDX-License-Identifier: Apache-2.0

CC ?= cc
PYTHON ?= python3
SYNTH ?= ../jottune-synth
WARN ?= -Wall -Wextra -Werror -pedantic
BUILD := $(abspath build)
ENGINE := $(BUILD)/synth
OBJECTS := $(addprefix $(ENGINE)/,fm_a1.o gen.o space.o fx.o field.o)
TABLES := $(ENGINE)/sp_binaural_tables.h
COMPILE = $(CC) -std=c99 -O2 $(WARN) $(CPPFLAGS) $(CFLAGS)
WITH_ENGINE = -DFM_PHASE64=1 -DFM_ENV64=1 -DFM_SINE_BITS=12 -DFM_EXP_BITS=10 \
	-I"$(SYNTH)" -I"$(SYNTH)/src/host" -I"$(ENGINE)"
PROGRAMS := build/jottune-pcm
ifeq ($(shell uname -s),Linux)
PROGRAMS += build/jottune-confine
endif

.PHONY: all engine check clean

all: $(PROGRAMS)

engine:
	$(MAKE) -C "$(SYNTH)" B="$(ENGINE)" SINE_BITS=12 EXP_BITS=10 PHASE64=1 ENV64=1 $(OBJECTS) $(TABLES)

# The synth's makefile decides which engine files are stale.
$(OBJECTS) $(TABLES): engine ;

build/jottune-pcm: src/pcm.c $(OBJECTS) $(TABLES)
	$(COMPILE) $(WITH_ENGINE) -o "$@" "$<" $(OBJECTS) $(LDFLAGS) -lm

# The filter with a settable sample counter, for the 12-hour renumbering test.
build/pcm-counter: tests/counter.c src/pcm.c $(OBJECTS) $(TABLES)
	$(COMPILE) $(WITH_ENGINE) -o "$@" "$<" $(OBJECTS) $(LDFLAGS) -lm

# The Linux launcher that confines each pipeline stage.
build/jottune-confine: src/confine.c
	mkdir -p build
	$(COMPILE) -o "$@" "$<" $(LDFLAGS)

check: all build/pcm-counter
	$(PYTHON) -B -m unittest discover -s tests -v

clean:
	rm -rf build
