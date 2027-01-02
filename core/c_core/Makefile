CC = gcc

ifndef WEATHER_PREFIX
  ifneq ($(CONDA_PREFIX),)
    ifneq ($(wildcard $(CONDA_PREFIX)/include/eccodes.h),)
      WEATHER_PREFIX := $(CONDA_PREFIX)
    endif
  endif
endif

ifndef WEATHER_PREFIX
  _CANDIDATE_PREFIXES := \
    $(HOME)/miniconda3/envs/weather \
    $(HOME)/miniforge3/envs/weather \
    $(HOME)/anaconda3/envs/weather \
    $(HOME)/mambaforge/envs/weather \
    $(HOME)/.conda/envs/weather \
    /opt/conda/envs/weather \
    /usr/local \
    /usr
  WEATHER_PREFIX := $(firstword $(foreach p,$(_CANDIDATE_PREFIXES),$(if $(wildcard $(p)/include/eccodes.h),$(p),)))
endif

ifneq ($(WEATHER_PREFIX),)
  ifneq ($(WEATHER_PREFIX),/usr)
    EXTRA_INC := -I$(WEATHER_PREFIX)/include
    EXTRA_LIB := -L$(WEATHER_PREFIX)/lib -Wl,-rpath,$(WEATHER_PREFIX)/lib
  endif
else
  EXTRA_INC := $(shell pkg-config --cflags eccodes 2>/dev/null)
  EXTRA_LIB := $(shell pkg-config --libs eccodes 2>/dev/null)
endif

ARCH_FLAGS ?= -march=native
CFLAGS = -O3 $(ARCH_FLAGS) -flto -fno-semantic-interposition -ffast-math -fno-finite-math-only -fno-math-errno -fopenmp -shared -fPIC -Wall -Wextra -std=c11 \
         -Iinclude -Isrc/core -Isrc/short_term -Isrc/short_term/ifs -Isrc/short_term/arpege -Isrc/short_term/arome_alt -Isrc/mid_term -Isrc/mid_term/ifs $(EXTRA_INC)
LDFLAGS = -flto -fno-semantic-interposition -pthread $(EXTRA_LIB) -leccodes -laec -lm

SRCS = \
	src/core/context.c \
	src/core/grib_decoder.c \
	src/core/physics.c \
	src/core/serializer.c \
	src/core/stats_ens.c \
	src/short_term/short_term_common.c \
	src/short_term/short_term_history.c \
	src/short_term/short_term_interp.c \
	src/short_term/short_term_wmo.c \
	src/short_term/ifs/ifs_short_grib.c \
	src/short_term/ifs/ifs_short.c \
	src/short_term/arpege/arpege_short_grib.c \
	src/short_term/arpege/arpege_short.c \
	src/short_term/arome_alt/arome_alt.c \
	src/mid_term/mid_term_common.c \
	src/mid_term/mid_term_wmo.c \
	src/mid_term/mid_term_interp.c \
	src/mid_term/ifs/ifs_mid_grib.c \
	src/mid_term/ifs/ifs_mid.c

HEADERS = \
	include/themeteo_api.h \
	include/themeteo_types.h \
	include/themeteo_grib.h \
	include/themeteo_physics.h \
	include/themeteo_serializer.h \
	include/themeteo_stats.h \
	include/themeteo_wmo.h \
	src/core/context_internal.h \
	src/core/simd_internal.h \
	src/short_term/short_term_common.h \
	src/short_term/ifs/ifs_short_internal.h \
	src/short_term/arpege/arpege_short_internal.h \
	src/short_term/arome_alt/arome_alt_internal.h \
	src/mid_term/mid_term_common.h \
	src/mid_term/ifs/ifs_mid_internal.h

TARGET = libthemeteo.so

all: $(TARGET)

$(TARGET): $(SRCS) $(HEADERS)
	@$(CC) $(CFLAGS) $(SRCS) $(LDFLAGS) -o $(TARGET) || ( \
		echo ""; \
		echo "❌ Échec de compilation de $(TARGET) (headers eccodes.h / libaec.h introuvables ou incomplets)."; \
		echo "💡 Solutions :"; \
		echo "   • Conda (recommandé) : conda install -c conda-forge eccodes libaec"; \
		echo "   • Debian / Ubuntu    : sudo apt install libeccodes-dev libaec-dev"; \
		echo "   • Préfixe custom     : make -C c_core WEATHER_PREFIX=/chemin/vers/env"; \
		echo ""; \
		exit 1 \
	)

clean:
	rm -f $(TARGET)

.PHONY: all clean
